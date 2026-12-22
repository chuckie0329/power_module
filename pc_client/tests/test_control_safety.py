"""Exercise controls while readbacks, connection and run identity change."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QSystemTrayIcon

from pc_client.app import RELAY_NAMES_KEY, RELAY_SEQUENCE, Window
from pc_client.relay_sequence import RelayNames, RelayStep, SequenceStore


class SafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        with (patch("pc_client.app.QSettings", return_value=settings),
              patch("pc_client.app.sequence_directory", return_value=self.root / "sequences"),
              patch("pc_client.app.usb_ports", return_value=[])):
            self.w = Window()
        self.addCleanup(self.close)
        self.w.worker.submit = Mock(side_effect=lambda action, coroutine: coroutine.close())
        self.w.change = Mock()
        self.w.info = dict(direct_control=True, device_id="mock", firmware="1.2.8",
                           protection_write=True, opp_write=True)
        self.live()
        self.w.show()
        self.app.processEvents()

    def close(self):
        self.w.info = {}
        self.w.jobs.clear()
        self.w.close()
        self.w.worker.thread.join(2)

    def live(self, rev=23, group=0, on=False, voltage=12000, current=1000, ocp=2000):
        self.w.state_read({
            "state_rev": rev, "mode": "running" if on else "off",
            "applied": dict(enabled=on, relay1=on, relay2=False, group=group,
                            voltage_mV=voltage, current_mA=current),
            "measured": {"fresh": True},
            "protection": dict(ovp_mV=15000, ocp_mA=ocp, opp_mW=20000,
                               ocp_step_mA=10 if ocp is not None else None),
        }, time.monotonic(), True)

    def test_switch_direction_locked_for_main_and_floating(self):
        w = self.w
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            for floating in (False, True):
                if floating:
                    w.show_floating()
                buttons = ((w.floating.output, w.floating.relays[1]) if floating
                           else (w.output_switch, w.relay[1]))
                for widget in buttons:
                    self.live(on=True)
                    self.assertTrue(widget.isEnabled())
                    QTest.mousePress(widget, Qt.MouseButton.LeftButton)
                    self.live(rev=24)
                    QTest.mouseRelease(widget, Qt.MouseButton.LeftButton)
                    w.change.assert_not_called()
                    self.live(on=True)
                    QTest.keyPress(widget, Qt.Key.Key_Space)
                    self.live(rev=24)
                    QTest.keyRelease(widget, Qt.Key.Key_Space)
                    w.change.assert_not_called()

    def test_held_pointer_reentering_button_is_not_another_press(self):
        self.live(on=True)
        button = self.w.output_switch
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        QTest.mouseMove(button, QPoint(-2, -2))
        self.live(rev=24)
        QTest.mouseMove(button, button.rect().center())
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        self.w.change.assert_not_called()
        QTest.keyClick(button, Qt.Key.Key_Space)
        self.assertEqual(self.w.change.call_args.args[1], "set_output")

    def test_session_change_and_expired_status_cancel_enable(self):
        w = self.w
        QTest.mousePress(w.output_switch, Qt.MouseButton.LeftButton)
        w.worker.client.relay_epoch += 1
        QTest.mouseRelease(w.output_switch, Qt.MouseButton.LeftButton)
        w.last_receipt -= 7
        w.output_switch.click()
        w.change.assert_not_called()
        w.output_switch.click()
        w.change.assert_called_once_with("关闭输出", "output_off", {})

    def test_stop_at_end_of_sequence_cannot_relaunch(self):
        w = self.w
        w.loaded_sequence = ("test", (RelayStep(0, None, None, True),))
        w.jobs.add(RELAY_SEQUENCE)
        w.render()
        QTest.mousePress(w.sequence_run, Qt.MouseButton.LeftButton)
        w.finished(RELAY_SEQUENCE, {"done": 1}, "")
        QTest.mouseRelease(w.sequence_run, Qt.MouseButton.LeftButton)
        w.worker.submit.assert_not_called()
        self.assertFalse(w.jobs)

    def test_ble_probe_keeps_emergency_off_available_without_offering_on(self):
        w = self.w
        w.kind = "ble"
        w.worker.client.unanswered_ble_request = 55
        w.info["group_select"] = True
        w.loaded_sequence = ("test", (RelayStep(0, True, None),))
        self.live()
        self.assertEqual(w.link_badge.text(), "核验应答中")
        for field in (w.voltage, w.group_selector, w.apply_output, w.relay[1], w.sequence_run):
            self.assertFalse(field.isEnabled())
        w.output_switch.click()
        w.change.assert_called_once_with("关闭输出", "output_off", {})
        w.worker.client.unanswered_ble_request = None
        self.live()
        self.assertEqual(w.link_badge.text(), "已连接")
        self.assertTrue(w.relay[1].isEnabled())
        self.assertEqual(w.output_switch.text(), "开启输出")

    def test_focused_but_unedited_voltage_follows_readback(self):
        w = self.w
        w.voltage.setFocus()
        self.app.processEvents()
        self.assertTrue(w.voltage.hasFocus())
        self.live(rev=24, voltage=3300)
        self.assertEqual(w.voltage.value(), 3.3)
        QTest.mouseClick(w.output_switch, Qt.MouseButton.LeftButton)
        self.assertEqual(w.change.call_args.args[2]["voltage_mV"], 3300)

    def test_typing_survives_readbacks_and_unedited_fields_stay_current(self):
        w = self.w
        w.voltage.setFocus()
        w.voltage.selectAll()
        QTest.keyClicks(w.voltage, "4.8")
        self.live()
        self.assertIn("4.8", w.voltage.text())
        w.ovp.setValue(14)
        self.live(rev=25, current=100, ocp=200)
        self.assertEqual((w.limit.value(), w.ocp.value()), (0.1, 0.2))
        w.apply_output.click()
        w.change.assert_not_called()
        self.assertIn("1000 变为 100", w.message.text())
        w.apply_protection.click()
        w.worker.submit.assert_not_called()
        w.voltage.clearFocus()
        self.assertFalse(w.output_dirty)
        self.assertEqual((w.voltage.value(), w.ovp.value()), (12, 15))
        w.voltage.setValue(4.8)
        w.apply_output.click()
        self.assertEqual(w.change.call_args.args[2], dict(enabled=False, voltage_mV=4800, current_mA=100))

    def test_current_edit_cannot_restore_previous_voltage_on_live_output(self):
        self.live(on=True)
        self.w.limit.setValue(1.2)
        self.live(rev=24, voltage=3300, on=True)
        self.w.apply_output.click()
        self.w.change.assert_not_called()
        self.assertEqual(self.w.voltage.value(), 3.3)
        self.assertFalse(self.w.output_dirty)

    def test_only_edited_ovp_preserves_untouched_ocp_readback(self):
        w = self.w
        self.live(ocp=200)
        w.ovp.setValue(14)
        # Snapshot the block before the simulated worker discards the coroutine.
        sent = []

        def capture(_action, coroutine):
            sent.extend(coroutine.cr_frame.f_locals["operations"])
            coroutine.close()

        w.worker.submit.side_effect = capture
        w.apply_protection.click()
        self.assertEqual(sent, [("set_protection", {"ovp_mV": 14000, "ocp_mA": 200})])

    def test_ocp_match_rejects_group_session_revision_and_unit_changes(self):
        w = self.w
        for update in (lambda: self.live(group=1, ocp=None), lambda: self.live(rev=24, ocp=None),
                       lambda: self.live(ocp=200), lambda: setattr(w.worker.client, "link", object())):
            self.live(ocp=None)
            with patch.object(QInputDialog, "getDouble", side_effect=lambda *_: (update() or 0.5, True)):
                w.match.click()
            w.change.assert_not_called()
        self.live(ocp=None)
        with patch.object(QInputDialog, "getDouble", return_value=(0.5, True)):
            w.match.click()
        w.change.assert_called_once_with("OCP 单位", "match_ocp", {"ocp_mA": 500}, revision=True)

    def test_missing_local_catalog_never_reuses_consumed_legacy_bindings(self):
        w = self.w
        legacy = RelayNames(("BOOT",), ("BOOT", None))
        w.group_settings.setValue(RELAY_NAMES_KEY, legacy.encode())
        self.assertEqual(w.load_relay_names(), legacy)
        w.save_relay_names(RelayNames(("BOOT",), (None, "BOOT")))
        w.sequence_store = SequenceStore(self.root / "new" / "sequences")
        self.assertEqual(w.load_relay_names().bindings, (None, None))
        self.assertFalse(w.relay_names_path.exists())

    def test_named_sequence_requires_wiring_even_before_first_migration(self):
        w = self.w
        w.group_settings.setValue(RELAY_NAMES_KEY, RelayNames(("BOOT",), ("BOOT", None)).encode())
        w.sequence_store.save("test", (RelayStep(0, None, None, named=(("BOOT", True),)),))
        w.relay_names = w.load_relay_names()
        w.refresh_sequence_selector("test")
        self.assertFalse(w.relay_names_path.exists())
        self.assertIn("核对接线", w.relay_name_config.text())
        self.assertFalse(w.sequence_run.isEnabled())
        self.assertFalse(w.start_relay_sequence(w.loaded_sequence[1]))
        w.worker.submit.assert_not_called()
        w.save_relay_names(RelayNames(("BOOT",), (None, "BOOT")))
        self.assertTrue(w.sequence_run.isEnabled())
        self.assertIn("K2", w.sequence_summary.text())

    def test_broken_sequence_does_not_disable_unrelated_physical_channel_file(self):
        w = self.w
        w.group_settings.setValue(RELAY_NAMES_KEY, RelayNames(("BOOT",), ("BOOT", None)).encode())
        w.sequence_store.save("physical", (RelayStep(0, True, None),))
        (w.sequence_store.directory / "broken.json").write_text("{")
        w.relay_names = w.load_relay_names()
        w.refresh_sequence_selector("physical")
        self.assertFalse(w.relay_names_error)
        self.assertEqual(w.relay_names.bindings, (None, None))
        self.assertTrue(w.sequence_run.isEnabled())
